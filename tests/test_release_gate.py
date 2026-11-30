import json
from importlib import import_module
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
try:
    publish_release = import_module('publish_release')
    from release_gate import PolicyError, REPO, release_plan
finally:
    sys.path.pop(0)

HEAT = 'release-20261127071459-6d0'
HEAT_VERSION = '0.1.0.post20261127071459+g6d0'


def pr(base, head='release-promotion', title: str | None = 'deploy v0.2', repo=REPO):
    return {'number': 33, 'title': title, 'base': {'ref': base, 'repo': {'full_name': REPO}},
            'head': {'ref': head, 'repo': {'full_name': repo} if repo else None}}


class ReleaseGateTests(unittest.TestCase):
    def test_main_requires_release_source_in_this_repo(self):
        self.assertEqual(release_plan(pr('main'), '0.1.0', '0.2'), ('0.2', 'latest', 'merge'))
        for base, old, new in [('main', '0.1.0', '0.2'), ('develop', '0.1.0', '0.1.1')]:
            for head, repo in [('work-loop', REPO), ('develop', REPO), ('release-', REPO),
                               ('release-promotion', 'fork/evolis'), ('release-promotion', None)]:
                with self.subTest(base=base, head=head, repo=repo), self.assertRaisesRegex(PolicyError, 'only accepts'):
                    release_plan(pr(base, head, repo=repo), old, new)

    def test_main_rejects_same_version_and_wrong_shape(self):
        for version in ('0.1', '0.1.0', '0.0', '0.2.1', '0.2.dev5+gabc'):
            with self.subTest(version=version), self.assertRaises(PolicyError):
                release_plan(pr('main', title=f'deploy v{version}'), '0.1.0', version)

    def test_pr_titles_are_not_release_gates(self):
        for title in ('Update release tools', 'Merge pull request #33 from owner/release-promotion', None):
            with self.subTest(title=title):
                self.assertEqual(release_plan(pr('main', title=title), '0.1', '0.2'), ('0.2', 'latest', 'merge'))
                self.assertEqual(release_plan(pr(HEAT, 'work-loop', title=title), '0.1.0', HEAT_VERSION),
                                 ('0.1.0.20261127071459.6d0', None, 'squash'))

    def test_develop_requires_the_next_preview(self):
        self.assertEqual(release_plan(pr('develop'), '0.1.0', '0.1.1'), ('0.1.1', 'preview', 'merge'))
        self.assertEqual(release_plan(pr('develop'), '0.1.1', '0.1.2'), ('0.1.2', 'preview', 'merge'))
        self.assertEqual(release_plan(pr('develop'), '0.1.2', '0.2.1'), ('0.2.1', 'preview', 'merge'))
        for version in ('0.1.0', '0.1.2', '0.1.8', '0.2.2', '0.0.1', HEAT_VERSION):
            with self.subTest(version=version), self.assertRaises(PolicyError):
                release_plan(pr('develop'), '0.1.2', version)

    def test_work_and_fork_refs_can_go_to_hot_test(self):
        for head, repo in [('work-loop', REPO), ('topic', 'fork/evolis'), ('release-other', REPO)]:
            self.assertEqual(release_plan(pr(HEAT, head, 'chore EVOLIS-33 Govern releases', repo), '0.1.0', HEAT_VERSION),
                             ('0.1.0.20261127071459.6d0', None, 'squash'))

    def test_hot_test_keeps_the_exact_develop_batch_prefix(self):
        from packaging.version import Version

        for base, batch, successor in [('0.2.1', '0.2.1', '0.2.2'), ('0.2.2', '0.2.2', '0.2.3'),
                                       ('0.2', '0.2.0', '0.2.1')]:
            with self.subTest(base=base):
                candidate = f'{batch}.post20261127071459+g6d0'
                self.assertEqual(release_plan(pr(HEAT, 'work-loop'), base, candidate),
                                 (f'{batch}.20261127071459.6d0', None, 'squash'))
                self.assertGreater(Version(candidate), Version(base))
                self.assertLess(Version(candidate), Version(successor))
        for wrong in ('0.2.1', '0.2.3', '0.3.0'):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(PolicyError, 'base version prefix 0.2.2'):
                release_plan(pr(HEAT, 'work-loop'), '0.2.2', f'{wrong}.post20261127071459+g6d0')

    def test_hot_test_rejects_wrong_version_suffix_or_reuse(self):
        valid = pr(HEAT, 'work-loop', 'chore EVOLIS-33 Govern releases')
        for version in ('0.1.0', '0.1.dev20261127071459+g6d0', '0.1.0.post20261127071458+g6d0',
                        '0.1.0.post20261127071459+ga1b'):
            with self.subTest(version=version), self.assertRaisesRegex(PolicyError, 'must match'):
                release_plan(valid, '0.1.0', version)
        with self.assertRaisesRegex(PolicyError, 'already taken'):
            release_plan(valid, HEAT_VERSION, HEAT_VERSION)

    def test_importable_rulesets_are_explicit(self):
        cases = [('main-develop', ['refs/heads/main', 'refs/heads/develop'], 'merge'),
                 ('release', ['refs/heads/release-*'], 'squash')]
        for name, targets, method in cases:
            data = json.loads((ROOT / '.github/rulesets' / f'{name}.json').read_text(encoding='utf-8'))
            self.assertEqual(data['enforcement'], 'active')
            self.assertEqual(data['bypass_actors'], [])
            self.assertEqual(data['conditions']['ref_name']['include'], targets)
            self.assertEqual(data['conditions']['ref_name']['exclude'], [])
            rules = {rule['type']: rule.get('parameters', {}) for rule in data['rules']}
            self.assertEqual(set(rules), {'deletion', 'non_fast_forward', 'pull_request', 'required_status_checks'})
            self.assertEqual(rules['pull_request']['allowed_merge_methods'], [method])
            self.assertEqual(rules['pull_request']['required_approving_review_count'], 0)
            self.assertTrue(rules['pull_request']['required_review_thread_resolution'])
            self.assertTrue(rules['required_status_checks']['strict_required_status_checks_policy'])
            self.assertEqual(rules['required_status_checks']['required_status_checks'],
                             [{'context': 'release-integration', 'integration_id': 15368}])

    def test_admin_pr_update_exception_is_separate_from_hard_gates(self):
        data = json.loads((ROOT / '.github/rulesets/owner-only-merge.json').read_text(encoding='utf-8'))
        self.assertEqual((data['target'], data['enforcement']), ('branch', 'active'))
        self.assertEqual(data['conditions']['ref_name'], {
            'include': ['refs/heads/main', 'refs/heads/develop', 'refs/heads/release-*'], 'exclude': [],
        })
        self.assertEqual(data['bypass_actors'], [
            {'actor_id': 5, 'actor_type': 'RepositoryRole', 'bypass_mode': 'pull_request'},
        ])
        self.assertEqual(data['rules'], [
            {'type': 'update', 'parameters': {'update_allows_fetch_and_merge': False}},
        ])


class PublishPlanTests(unittest.TestCase):
    def landed_plan(self, base, version, source, title, parent_count, expected_error=None):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / 'repo'
            remote = root / 'remote.git'
            subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)

            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], text=True).rstrip('\n')

            def commit_tree(subject, *parents):
                tree = git('write-tree')
                return git('commit-tree', tree, *[arg for sha in parents for arg in ('-p', sha)], '-m', subject)

            git('config', 'user.name', 'Evolis test')
            git('config', 'user.email', 'fixture@example.invalid')
            pyproject = repo / 'pyproject.toml'
            pyproject.write_text('[project]\nversion = "0.1.0"\n', encoding='utf-8')
            git('add', 'pyproject.toml')
            initial = commit_tree('Initial release')
            pyproject.write_text(f'[project]\nversion = "{version}"\n', encoding='utf-8')
            git('add', 'pyproject.toml')
            head = commit_tree('Prepare next version', initial)
            landed = commit_tree(title, *(initial, head)[:parent_count])
            git('push', '--quiet', remote.as_uri(), f'{landed}:refs/heads/{base}')
            data = pr(base, head=source, title='Version rollout')
            data.update(merged=True, merge_commit_sha=landed)
            data['head']['sha'] = head
            gh = SimpleNamespace(check_output=lambda args, text: json.dumps(data))
            with patch.object(sys.modules['release_gate'], 'git', git), \
                    patch.multiple(publish_release, git=git, ORIGIN=remote.as_uri(), subprocess=gh):
                if expected_error:
                    with self.assertRaisesRegex(PolicyError, expected_error):
                        publish_release.plan(33)
                    return None, landed
                self.assertEqual(git('show', '-s', '--format=%b', landed), '')
                self.assertEqual(git('ls-remote', '--tags', remote.as_uri()), '')
                return publish_release.plan(33), landed

    def test_main_can_plan_from_github_default_merge_subject(self):
        source = 'release-promote-main-20261127071459-6d0'
        plan, landed = self.landed_plan('main', '0.2', source,
                                       f'Merge pull request #33 from HuAzurestar/{source}', 2)
        self.assertEqual(plan, ('main', landed, '0.2', '0.2', 'latest'))

    def test_hot_test_can_plan_from_squash_without_body(self):
        for subject in ('Update packaging (#33)', 'chore EVOLIS-33 Update packaging'):
            with self.subTest(subject=subject):
                plan, landed = self.landed_plan(HEAT, HEAT_VERSION, 'work-loop', subject, 1)
                self.assertEqual(plan, (HEAT, landed, HEAT_VERSION, '0.1.0.20261127071459.6d0', None))

    def test_publisher_still_rejects_wrong_landed_merge_shape(self):
        self.landed_plan('main', '0.2', 'release-promotion', 'deploy v0.2', 1, 'requires a merge commit')
        self.landed_plan(HEAT, HEAT_VERSION, 'work-loop', 'chore EVOLIS-33 Update packaging', 2, 'one-parent squash')
