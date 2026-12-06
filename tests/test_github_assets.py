"""Resolve immutable Git objects with real, isolated Git repositories and no network."""

import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from evolis.connectors.git.github_assets import github_asset_resolver
from evolis.core.assets.github_resolver import AssetResolutionError, GitHubAssetRef


def _git(path: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
               GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
    return subprocess.run(['git', *args], cwd=path, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


class GitHubAssetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / 'cache'
        self.main = self.root / 'asset-repo'
        self.upstream = self.root / 'upstream-repo'
        for repo in (self.main, self.upstream):
            repo.mkdir()
            _git(repo, 'init', '--initial-branch=main', '--object-format=sha1', '--template=')
        self.resolver = github_asset_resolver(self.cache)
        self.urls = {'owner/assets': self.main.as_uri(), 'vendor/skills': self.upstream.as_uri()}
        url_patch = patch('evolis.connectors.git.github_assets._github_url', side_effect=self.urls.__getitem__)
        self.transport = url_patch.start()
        self.addCleanup(url_patch.stop)

        def run(cwd, git, *args, env, https_only=False):
            # Real Git and arguments, with a fixture-only local transport allowlist.
            fixture_env = {**env, 'GIT_ALLOW_PROTOCOL': 'file' if https_only else '',
                           'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_LAZY_FETCH': '1'}
            return subprocess.run([git, *args], cwd=cwd, env=fixture_env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=60)

        runner_patch = patch('evolis.connectors.git.github_assets.run_local_git_bytes', side_effect=run)
        runner_patch.start()
        self.addCleanup(runner_patch.stop)

    def _commit(self, repo, files):
        for name, value in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        _git(repo, 'add', '--all')
        tree = _git(repo, 'write-tree')
        parents = ['-p', _git(repo, 'rev-parse', 'HEAD')] if (repo / '.git/refs/heads/main').exists() else []
        sha = _git(repo, 'commit-tree', tree, *parents, '-m', 'Fixture objects')
        _git(repo, 'update-ref', 'refs/heads/main', sha)
        return sha

    def _pin(self, path, commit, tree):
        data = ('---\nname: pointer\nmetadata:\n'
                '  upstream_url: "https://github.com/vendor/skills"\n'
                '  upstream_branch: "unusable-tracking-hint"\n'
                f'  upstream_path: "{path}"\n  upstream_commit: "{commit}"\n  upstream_tree: "{tree}"\n'
                '---\nNot executable as a Skill.\n')
        return data.encode()

    def test_reference_rejects_floating_and_unsafe_inputs(self):
        commit = 'a' * 40
        self.assertEqual(str(GitHubAssetRef.parse(f'github:Owner/Repo@{commit.upper()}:skills/ref/SKILL.md')),
                         f'github:owner/repo@{commit}:skills/ref/SKILL.md')
        for ref in (
            'github:owner/repo@main:skills/ref', 'github:owner/repo@v1.0.0:skills/ref',
            'github:owner/repo@1234567:skills/ref', f'github:../repo@{commit}:x',
            f'github:owner/repo@{commit}:/abs', f'github:owner/repo@{commit}:a/../../b',
            f'github:owner/repo@{commit}:a/.git/b', f'github:owner/repo@{commit}:a\\b',
            f'github:owner/repo@{commit}:a//b', f'github:owner/repo@{commit}:a/%2e%2e',
        ):
            with self.subTest(ref=ref), self.assertRaises(AssetResolutionError):
                self.resolver.resolve_asset(ref)
        self.transport.assert_not_called()

    def test_exact_blob_tree_and_offline_cache(self):
        files = {'assets/p/PROMPT.md': b'prompt\r\n\x00\xff\n', 'assets/p/sub/support.txt': b'reference\n'}
        commit = self._commit(self.main, files)
        later = self._commit(self.main, {'assets/p/PROMPT.md': b'not pinned'})
        self.assertNotEqual(commit, later)
        ref = f'github:owner/assets@{commit}:assets/p'
        result = self.resolver.resolve_asset(ref)
        self.assertEqual(result.asset.tree_sha, _git(self.main, 'rev-parse', f'{commit}:assets/p'))
        self.assertEqual(result.asset.commit_sha, commit)
        self.assertIsNone(result.upstream)
        with self.assertRaises(TypeError):
            result.content.files['PROMPT.md'] = b'tampered'
        self.transport.side_effect = AssertionError('must not fetch warm cache')
        offline = github_asset_resolver(self.cache)
        self.assertEqual(offline.resolve_asset(ref), result)
        blob = offline.resolve_asset(ref + '/PROMPT.md')
        self.assertEqual(blob.asset.blob_sha, _git(self.main, 'rev-parse', f'{commit}:assets/p/PROMPT.md'))
        self.assertEqual(blob.content.files['PROMPT.md'], files['assets/p/PROMPT.md'])
        self.assertEqual(result.content.files['sub/support.txt'], b'reference\n')
        with self.assertRaises(AssetResolutionError):
            offline.resolve_asset(ref + '/missing')
        self.assertEqual(self.transport.call_count, 1)
        snapshot, = self.cache.iterdir()
        self.assertTrue((snapshot / 'objects').is_dir())
        self.assertFalse((snapshot / 'assets').exists())
        self.assertFalse((snapshot / 'FETCH_HEAD').exists())

    def test_pointer_verifies_both_trees_and_cache_includes_support_files(self):
        skill = b'---\nname: upstream\n---\n# Upstream Skill\n'
        upstream = self._commit(self.upstream, {'skills/ref/SKILL.md': skill, 'skills/ref/support.txt': b'one'})
        tree = _git(self.upstream, 'rev-parse', f'{upstream}:skills/ref')
        upstream2 = self._commit(self.upstream, {'skills/ref/support.txt': b'two'})
        tree2 = _git(self.upstream, 'rev-parse', f'{upstream2}:skills/ref')
        self.assertNotEqual(tree, tree2)
        path = 'skills/pointer/SKILL.md'
        main = self._commit(self.main, {path: self._pin('skills/ref', upstream, tree)})
        main2 = self._commit(self.main, {path: self._pin('skills/ref', upstream2, tree2)})
        first = self.resolver.resolve_asset(f'github:owner/assets@{main}:{path}')
        second = self.resolver.resolve_asset(f'github:owner/assets@{main2}:skills/pointer')
        self.assertEqual(first.asset.commit_sha, main)
        self.assertEqual(first.asset.tree_sha, _git(self.main, 'rev-parse', f'{main}:skills/pointer'))
        self.assertNotEqual(first.asset.tree_sha, second.asset.tree_sha)
        self.assertEqual(first.content.commit_sha, upstream)
        self.assertEqual(first.content.tree_sha, tree)
        self.assertEqual(second.content.tree_sha, tree2)
        self.assertEqual(dict(first.content.files), {'SKILL.md': skill, 'support.txt': b'one'})
        self.assertEqual(dict(second.content.files), {'SKILL.md': skill, 'support.txt': b'two'})
        self.transport.side_effect = AssertionError('must not fetch either warm commit')
        self.assertEqual(github_asset_resolver(self.cache).resolve_asset(first.reference), first)

    def test_bad_pointers_never_return_descriptor_body(self):
        upstream = self._commit(self.upstream, {'skills/ref/SKILL.md': b'# content', 'no-entry/note': b'x'})
        tree = _git(self.upstream, 'rev-parse', f'{upstream}:no-entry')
        path = 'skills/ref/SKILL.md'
        for desc in (
            self._pin('skills/ref', upstream, '0' * 40),  # Mismatched tree.
            self._pin('no-entry', upstream, tree),  # Missing entry point.
            self._pin('missing', upstream, tree),
            self._pin('skills/ref', 'f' * 40, tree),  # Missing commit, even though the branch exists.
            self._pin('skills/ref', 'main', tree),  # Floating.
            self._pin('skills/ref/SKILL.md', upstream, _git(self.upstream, 'rev-parse', f'{upstream}:{path}')),
            self._pin('skills/ref', upstream, tree).replace(b'upstream_tree', b'other_tree'),
            self._pin('skills/ref', upstream, tree).replace(b'upstream_branch', b'other_branch'),
            self._pin('skills/ref', upstream, tree).replace(b'https://github.com/', b'https://not-github.invalid/'),
            b'---\nmetadata:\n  upstream_commit: one\n  upstream_commit: two\n---\n',
        ):
            with self.subTest(desc=desc):
                commit = self._commit(self.main, {path: desc})
                with self.assertRaises(AssetResolutionError):
                    self.resolver.resolve_asset(f'github:owner/assets@{commit}:skills/ref')
        self.assertFalse(list(self.cache.glob('.fetch-*')))

    def test_links_and_noncommit_are_rejected(self):
        first = self._commit(self.main, {'skills/ref/SKILL.md': b'# Skill'})
        link = self.main / 'skills/ref/link'
        link.symlink_to('SKILL.md')
        with_symlink = self._commit(self.main, {})
        _git(self.main, 'update-index', '--add', '--cacheinfo', f'160000,{first},gitlink')
        commit_tree = _git(self.main, 'write-tree')
        with_gitlink = _git(self.main, 'commit-tree', commit_tree, '-p', with_symlink, '-m', 'Gitlink fixture')
        _git(self.main, 'update-ref', 'refs/heads/main', with_gitlink)
        blob = _git(self.main, 'rev-parse', f'{first}:skills/ref/SKILL.md')
        for oid, path in ((with_symlink, 'skills/ref'), (with_symlink, 'skills/ref/link'),
                          (with_gitlink, 'gitlink'), (blob, 'skills/ref')):
            with self.subTest(path=path), self.assertRaises(AssetResolutionError):
                self.resolver.resolve_asset(f'github:owner/assets@{oid}:{path}')

    def test_version_prefers_scoped_annotated_tag_and_falls_back_only_if_absent(self):
        path = 'prompts/p'
        old = self._commit(self.main, {f'{path}/PROMPT.md': b'global'})
        new = self._commit(self.main, {f'{path}/PROMPT.md': b'scoped'})
        _git(self.main, 'tag', 'v1.0.0', old)
        _git(self.main, 'tag', 'v1.1.0', old)
        _git(self.main, 'tag', '-a', f'{path}/v1.0.0', new, '-m', 'Annotated pin')
        _git(self.main, 'tag', f'{path}/v1.1.0', _git(self.main, 'rev-parse', f'{new}:{path}'))
        result = self.resolver.resolve_version('owner/assets', path, '1.0.0')
        self.assertEqual(result.reference.commit_sha, new)
        self.assertEqual(result.content.files['PROMPT.md'], b'scoped')
        self.assertEqual(self.resolver.resolve_version('owner/assets', path + '/PROMPT.md', '1.0.0')
                         .reference.commit_sha, old)
        with self.assertRaises(AssetResolutionError):  # Scoped exists, but it is not a commit.
            self.resolver.resolve_version('owner/assets', path, '1.1.0')
        with self.assertRaisesRegex(AssetResolutionError, 'No scoped or repository release tag'):
            self.resolver.resolve_version('owner/assets', path, '5.0.0')
        with self.assertRaisesRegex(AssetResolutionError, 'X.Y.Z'):
            self.resolver.resolve_version('owner/assets', path, 'main')
        _git(self.main, 'tag', '-f', f'{path}/v1.0.0', old)
        self.assertEqual(self.resolver.resolve_version('owner/assets', path, '1.0.0').reference.commit_sha, old)
        self.urls['owner/assets'] = (self.root / 'missing.git').as_uri()
        with self.assertRaisesRegex(AssetResolutionError, 'ls-remote failed'):
            self.resolver.resolve_version('owner/assets', path, '1.0.0')
        self.assertEqual(self.resolver.resolve_asset(result.reference), result)

    def test_concurrent_cold_readers_see_complete_objects(self):
        commit = self._commit(self.main, {'assets/p/PROMPT.md': b'contents'})
        ref = f'github:owner/assets@{commit}:assets/p'
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.resolver.resolve_asset, [ref] * 3))
        self.assertTrue(all(item == results[0] for item in results))
        self.assertEqual(len(list(self.cache.iterdir())), 1)
