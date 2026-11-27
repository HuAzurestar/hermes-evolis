import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
try:
    from release_gate import PolicyError, REPO, release_plan
finally:
    sys.path.pop(0)

HEAT = 'release-20261127071459-6d0'
HEAT_VERSION = '0.1.dev20261127071459+g6d0'


def pr(base, head='release-promotion', title='deploy v0.2', repo=REPO):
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

    def test_main_rejects_same_version_wrong_shape_and_wrong_title(self):
        for version in ('0.1', '0.1.0', '0.0', '0.2.1', '0.2.dev5+gabc'):
            with self.subTest(version=version), self.assertRaises(PolicyError):
                release_plan(pr('main', title=f'deploy v{version}'), '0.1.0', version)
        with self.assertRaisesRegex(PolicyError, 'PR title'):
            release_plan(pr('main', title='release 0.2'), '0.1', '0.2')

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
                             ('0.1.20261127071459.6d0', None, 'squash'))

    def test_hot_test_rejects_wrong_version_suffix_or_number_or_reuse(self):
        valid = pr(HEAT, 'work-loop', 'chore EVOLIS-33 Govern releases')
        for version in ('0.1.0', '0.1.dev20261127071458+g6d0', '0.1.dev20261127071459+ga1b'):
            with self.subTest(version=version), self.assertRaisesRegex(PolicyError, 'must match'):
                release_plan(valid, '0.1.0', version)
        with self.assertRaisesRegex(PolicyError, 'already taken'):
            release_plan(valid, HEAT_VERSION, HEAT_VERSION)
        with self.assertRaisesRegex(PolicyError, 'PR title'):
            release_plan(pr(HEAT, title='chore EVOLIS-34 Wrong PR'), '0.1.0', HEAT_VERSION)

    def test_importable_rulesets_are_explicit(self):
        cases = [('main-develop', ['refs/heads/main', 'refs/heads/develop'], 'merge'),
                 ('release', ['refs/heads/release-*'], 'squash')]
        for name, targets, method in cases:
            data = json.loads((ROOT / '.github/rulesets' / f'{name}.json').read_text(encoding='utf-8'))
            self.assertEqual(data['enforcement'], 'active')
            self.assertEqual(data['bypass_actors'], [])
            self.assertEqual(data['conditions']['ref_name']['include'], targets)
            rules = {rule['type']: rule.get('parameters', {}) for rule in data['rules']}
            self.assertEqual(rules['pull_request']['allowed_merge_methods'], [method])
            self.assertTrue(rules['required_status_checks']['strict_required_status_checks_policy'])
            self.assertEqual(rules['required_status_checks']['required_status_checks'], [{'context': 'release-integration'}])
