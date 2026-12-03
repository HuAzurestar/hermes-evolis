from copy import deepcopy
import unittest
from unittest.mock import patch

from evolis import math_lean_gate as gate
from evolis.workspace import WorkspaceError


class MathLeanFileGateTests(unittest.TestCase):
    def setUp(self):
        self.repo = 'owner/paper'
        self.head = 'a' * 40
        self.pr = {'number': 7, 'state': 'open', 'merged': False, 'changed_files': 1,
                   'head': {'sha': self.head, 'ref': 'work-paper', 'repo': {'full_name': self.repo}},
                   'base': {'sha': 'b' * 40, 'ref': 'main', 'repo': {'full_name': self.repo}}}

    def check(self, pages, lean_dir='proofs', *, current=None):
        with (patch.object(gate.gh, '_cli', return_value=pages) as files,
              patch.object(gate.gh, '_gh', return_value=self.pr if current is None else current) as pr_read):
            gate.require_no_lean_changes('cwd', self.repo, self.pr, lean_dir)
        files.assert_called_once_with(
            ['gh', 'api', '--hostname', 'github.com', '--method', 'GET', '--paginate', '--slurp',
             'repos/owner/paper/pulls/7/files?per_page=100'], 'GitHub paper_only PR file read', 'cwd')
        pr_read.assert_called_once_with('cwd', 'repos/owner/paper/pulls/7')

    def test_allows_manuscript_and_files_outside_the_exact_lean_directory(self):
        self.pr['changed_files'] = 4
        self.check([[{'filename': 'paper/main.tex', 'status': 'modified'},
                     {'filename': 'proofs/README.md', 'status': 'modified'}],
                    [{'filename': 'proofs-examples/Other.lean', 'status': 'modified'},
                     {'filename': 'tools/Other.lean', 'status': 'modified'}]])

    def test_blocks_added_modified_and_removed_lean_files_on_later_pages(self):
        self.pr['changed_files'] = 2
        for status in ('added', 'modified', 'removed'):
            with self.subTest(status=status), self.assertRaisesRegex(WorkspaceError, 'Run in full mode'):
                self.check([[{'filename': 'main.tex', 'status': 'modified'}],
                            [{'filename': 'Proofs/nested/Example.LEAN', 'status': status}]])

    def test_renames_check_both_paths(self):
        for old, new in (('proofs/Example.lean', 'outside/Example.lean'),
                         ('outside/Example.lean', 'proofs/Example.lean'),
                         ('proofs/Example.lean', 'proofs/Example.txt')):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(WorkspaceError, 'Run in full mode'):
                self.check([[{'filename': new, 'previous_filename': old, 'status': 'renamed'}]])

    def test_root_lean_dir_blocks_lean_anywhere(self):
        with self.assertRaisesRegex(WorkspaceError, 'Run in full mode'):
            self.check([[{'filename': 'nested/Example.lean', 'status': 'modified'}]], '.')

    def test_rejects_incomplete_or_malformed_diff(self):
        row = {'filename': 'main.tex', 'status': 'modified'}
        for pages in ([[]], [[row], [row]], [row], [[{'filename': 'main.tex', 'status': 'renamed'}]],
                      [[{'filename': '../main.tex', 'status': 'modified'}]],
                      [[{'filename': 'main.tex', 'status': []}]], None):
            with self.subTest(pages=pages), self.assertRaisesRegex(WorkspaceError, 'paper_only PR'):
                self.check(pages)
        self.pr['changed_files'] = 3001
        with (patch.object(gate.gh, '_cli') as files,
              self.assertRaisesRegex(WorkspaceError, 'GitHub limit')):
            gate.require_no_lean_changes('cwd', self.repo, self.pr, 'proofs')
        files.assert_not_called()

    def test_rejects_drift_in_head_base_refs_or_count(self):
        row = {'filename': 'main.tex', 'status': 'modified'}
        for side, field, value in (('head', 'sha', 'c' * 40), ('base', 'sha', 'd' * 40),
                                   ('base', 'ref', 'develop'), ('head', 'ref', 'other'),
                                   (None, 'changed_files', 2)):
            current = deepcopy(self.pr)
            (current if side is None else current[side])[field] = value
            with self.subTest(side=side, field=field), self.assertRaisesRegex(WorkspaceError, 'PR'):
                self.check([[row]], current=current)
