from importlib import import_module
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    cd = import_module('release_cd')
finally:
    sys.path.pop(0)

TARGET = 'release-20261127091012-fae'
SHA = 'a' * 40
REF = f'refs/heads/{TARGET}'
VERSION = '0.1.2.post20261127091012+gfae'
TAG = '0.1.2.20261127091012.fae'


def record(target=TARGET, sha=SHA, *, number=35, merged=True, repo=cd.REPO):
    return {'number': number, 'base': {'ref': target, 'repo': {'full_name': repo}},
            'merge_commit_sha': sha, 'merged_at': '2026-11-27T09:10:12Z' if merged else None}


class ReleaseCDTests(unittest.TestCase):
    def from_push(self, pages, authorized=(TARGET, SHA, VERSION, TAG, None), ref=REF, sha=SHA):
        reader = Mock(return_value=pages)
        plan = Mock(return_value=authorized)
        return cd.plan_push(ref, sha, reader, plan, lambda _: None), reader, plan

    def test_only_exact_merged_pr_qualifies_across_pages(self):
        pages = [[record(merged=False), record(repo='fork/evolis'), record(target='main')],
                 [record(sha='b' * 40), record()]]
        result, reader, plan = self.from_push(pages)
        self.assertEqual(result, {'pr': 35, 'tag': TAG, 'version': VERSION})
        reader.assert_called_once_with(SHA)
        plan.assert_called_once_with(35)

    def test_direct_push_without_merged_pr_skips(self):
        result, reader, plan = self.from_push([[record(merged=False), record(sha='b' * 40)]])
        self.assertIsNone(result)
        self.assertEqual(reader.call_count, 4)
        plan.assert_not_called()

    def test_pr_lookup_retries_transient_empty_result(self):
        lookup = Mock(side_effect=[[[]], [[record()]]])
        wait = Mock()
        self.assertEqual(cd.plan_push(REF, SHA, lookup, Mock(return_value=(TARGET, SHA, VERSION, TAG, None)), wait)['tag'], TAG)
        wait.assert_called_once_with(5)

    def test_branch_tags_and_promotion_source_never_publish(self):
        for ref in ('refs/tags/0.2', 'refs/heads/work-loop', 'refs/heads/release-promote-main-x'):
            with self.subTest(ref=ref):
                result, reader, plan = self.from_push([[record()]], ref=ref)
                self.assertIsNone(result)
                reader.assert_not_called()
                plan.assert_not_called()

    def test_ambiguous_commit_and_inconsistent_plan_fail(self):
        with self.assertRaisesRegex(cd.PolicyError, 'multiple merged PRs'):
            self.from_push([[record(), record(number=36)]])
        with self.assertRaisesRegex(cd.PolicyError, 'no longer matches'):
            self.from_push([[record()]], authorized=(TARGET, 'b' * 40, VERSION, TAG, None))
        with self.assertRaisesRegex(cd.PolicyError, 'fixed tag'):
            self.from_push([[record()]], authorized=(TARGET, SHA, VERSION, 'latest', None))

    def test_cd_calculates_fixed_tags_not_aliases(self):
        self.assertEqual(cd.fixed_tag(TARGET, VERSION), TAG)
        self.assertEqual(cd.fixed_tag('develop', '0.2.1'), '0.2.1')
        self.assertEqual(cd.fixed_tag('main', '0.2'), '0.2')
        for target, version in [(TARGET, '0.1.2.post20261127091012+gabc'),
                                (TARGET, '0.1.dev20261127091012+gfae'), ('main', '0.2.1'), ('develop', '0.2')]:
            with self.subTest(target=target, version=version), self.assertRaises(cd.PolicyError):
                cd.fixed_tag(target, version)
