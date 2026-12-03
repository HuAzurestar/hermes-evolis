import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import evolis.github_delivery as gh
from evolis.math_pdf_candidate import read_candidate, validate_dual_pdf_report
from evolis.multica_intake import BIND
from evolis.workspace import WorkspaceError


def uid(number):
    return f'00000000-0000-4000-8000-{number:012d}'


WORKSPACE, ISSUE, PROJECT, COMMENT, ATTACHMENT, BUILDER, OTHER = map(uid, range(1, 8))
HEAD = 'ab' * 20
BASE = 'cd' * 20
BASELINE, BUILDER_RUN = map(uid, range(8, 10))


class MathPdfCandidateTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / 'worktree'
        self.cwd.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=self.cwd, check=True)
        self.git_origin('Owner/Paper')
        (self.root / 'evolis').mkdir()
        (self.root / 'evolis' / 'multica.json').write_text(json.dumps({
            'server_url': 'https://multica.example/deploy', 'cli_profile': 'review', 'scopes': [
                {'workspace_id': WORKSPACE, 'project_id': PROJECT, 'repository': 'Owner/Paper'}],
        }), encoding='utf-8')
        self.snapshot = {'definition': {'id': 'math-paper'}, 'decisions': [{
            'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok', 'multica_binding': {
                'workspace_id': WORKSPACE, 'issue_id': ISSUE, 'project_id': PROJECT,
                'repository': 'owner/paper'},
        }]}
        self.candidate = {'workspace_id': WORKSPACE, 'issue_id': ISSUE, 'repository': 'Owner/Paper',
                          'pr_number': 1, 'head_sha': HEAD, 'comment_id': COMMENT,
                          'attachment_id': ATTACHMENT}
        self.issue = {'id': ISSUE, 'workspace_id': WORKSPACE, 'project_id': PROJECT}
        self.pr = {'number': 1, 'state': 'open', 'merged': False, 'draft': True,
                   'base': {'repo': {'full_name': 'Owner/Paper'}},
                   'head': {'repo': {'full_name': 'owner/PAPER'}, 'sha': HEAD}}
        self.pdf = {'id': ATTACHMENT, 'issue_id': ISSUE, 'workspace_id': WORKSPACE, 'comment_id': COMMENT,
                    'uploader_id': BUILDER, 'uploader_type': 'agent', 'filename': '论文.PDF',
                    'content_type': 'application/pdf', 'size_bytes': 4096,
                    'download_url': 'https://storage.example/signed'}
        self.comment = {'id': COMMENT, 'issue_id': ISSUE, 'author_id': BUILDER, 'author_type': 'agent',
                        'attachments': [self.pdf]}
        multica = ['multica', '--profile', 'review', '--server-url', 'https://multica.example/deploy',
                   '--workspace-id', WORKSPACE, 'issue']
        self.calls = [
            call([*multica, 'get', ISSUE, '--output', 'json'], 'Multica issue read', self.cwd),
            call(['gh', 'api', '--hostname', 'github.com', '--method', 'GET', 'repos/owner/paper/pulls/1'],
                 'GitHub API', self.cwd, data=None),
            call([*multica, 'comment', 'list', ISSUE, '--thread', COMMENT, '--full', '--output', 'json'],
                 'Multica comment read', self.cwd),
        ]

    def git_origin(self, repo):
        subprocess.run(['git', 'config', 'remote.origin.url', f'https://github.com/{repo}.git'],
                       cwd=self.cwd, check=True)

    def read(self, **overrides):
        return read_candidate(**{**dict(root=self.root, snapshot=self.snapshot, cwd=self.cwd,
                                        candidate=self.candidate, builder_id=BUILDER), **overrides})

    def test_reads_exact_targets_and_returns_only_review_identity(self):
        with patch.object(gh, '_cli', side_effect=[{'issue': self.issue}, self.pr, [self.comment]]) as cli:
            result = self.read(candidate={**self.candidate, 'pr_url': 'not used', 'download_url': 'not used'})
        self.assertEqual(cli.call_args_list, self.calls)
        self.assertEqual(result, {**self.candidate, 'repository': 'owner/paper'})

    def test_invalid_input_and_scope_stop_before_remote_reads(self):
        with patch.object(gh, '_cli') as cli:
            for overrides in (dict(cwd=None), dict(snapshot={'definition': {'id': 'other'}}),
                              dict(builder_id='not a UUID'), dict(candidate=None)):
                with self.subTest(overrides=overrides), self.assertRaises(WorkspaceError):
                    self.read(**overrides)
            for key, value in [('pr_number', True), ('pr_number', 0), ('head_sha', 'abc123'),
                               ('head_sha', HEAD.upper()), ('comment_id', 'short'), ('attachment_id', None),
                               ('workspace_id', OTHER), ('issue_id', OTHER), ('repository', 'owner/other'),
                               ('repository', 'owner/paper?redirect')]:
                with self.subTest(key=key, value=value), self.assertRaises(WorkspaceError):
                    self.read(candidate={**self.candidate, key: value})
            self.git_origin('Owner/Other')
            with self.assertRaisesRegex(WorkspaceError, 'origin'):
                self.read()
            cli.assert_not_called()

    def test_missing_or_drifted_issue_rejected(self):
        for row in (None, {**self.issue, 'project_id': OTHER}, {**self.issue, 'workspace_id': OTHER},
                    {**self.issue, 'id': OTHER}):
            with self.subTest(issue=row), patch.object(gh, '_cli', return_value=row) as cli:
                with self.assertRaisesRegex(WorkspaceError, 'issue identity changed'):
                    self.read()
                self.assertEqual(cli.call_args_list, self.calls[:1])

    def test_wrong_closed_or_stale_pr_never_reads_pdf(self):
        for row in ([], *({**self.pr, **overrides} for overrides in [
            {'number': True}, {'number': 2}, {'state': 'closed'}, {'merged': True}, {'merged': None},
            {'base': {'repo': {'full_name': 'owner/other'}}}, {'head': None}, {'head': {'repo': True}},
            {'head': {**self.pr['head'], 'sha': 'f' * 40}},
            {'head': {'repo': {'full_name': 'fork/paper'}, 'sha': HEAD}},
        ])):
            with self.subTest(pr=row), patch.object(gh, '_cli', side_effect=[self.issue, row]) as cli:
                with self.assertRaisesRegex(WorkspaceError, 'exact head'):
                    self.read()
                self.assertEqual(cli.call_args_list, self.calls[:2])

    def assert_thread_rejected(self, rows, error):
        with patch.object(gh, '_cli', side_effect=[self.issue, self.pr, rows]) as cli:
            with self.assertRaisesRegex(WorkspaceError, error):
                self.read()
            self.assertEqual(cli.call_args_list, self.calls)

    def test_must_be_unique_comment_on_bound_issue_by_builder(self):
        for rows in ([], [self.comment, self.comment], [{**self.comment, 'issue_id': OTHER}],
                     [{**self.comment, 'id': OTHER}]):
            self.assert_thread_rejected(rows, 'one exact PDF comment')
        for override in ({'author_id': OTHER}, {'author_type': 'member'}, {'author_type': None}):
            self.assert_thread_rejected([{**self.comment, **override}], 'configured builder Agent')

    def test_pdf_must_be_attached_to_selected_comment_not_just_in_thread_or_prose(self):
        for attachments, error in [(None, 'provider attachment'), (ATTACHMENT, 'provider attachment'),
                                   ([ATTACHMENT], 'provider attachment'), ([], 'one exact PDF attachment'),
                                   ([{**self.pdf, 'id': OTHER}], 'one exact PDF attachment'),
                                   ([self.pdf, self.pdf], 'one exact PDF attachment')]:
            with self.subTest(attachments=attachments):
                self.assert_thread_rejected([
                    {**self.comment, 'attachments': attachments, 'content': f'PDF: {ATTACHMENT}'},
                    {**self.comment, 'id': OTHER, 'parent_id': COMMENT},
                ], error)
        for key, value in [('workspace_id', OTHER), ('issue_id', OTHER), ('comment_id', OTHER),
                           ('uploader_id', OTHER), ('uploader_type', 'member')]:
            with self.subTest(field=key):
                self.assert_thread_rejected([{**self.comment, 'attachments': [{**self.pdf, key: value}]}],
                                            'bound paper comment and builder')

    def test_requires_nonempty_pdf_metadata(self):
        for key, value in [('filename', 'paper.pdf.txt'), ('filename', '../paper.pdf'), ('filename', '.pdf'),
                           ('filename', None), ('content_type', 'text/plain'), ('content_type', None),
                           ('size_bytes', 0), ('size_bytes', True)]:
            with self.subTest(field=key, value=value):
                self.assert_thread_rejected([{**self.comment, 'attachments': [{**self.pdf, key: value}]}],
                                            'nonempty PDF')

    def test_provider_failure_cannot_produce_candidate(self):
        for idx in range(3):
            prior = [self.issue, self.pr, [self.comment]][:idx]
            with patch.object(gh, '_cli', side_effect=[*prior, WorkspaceError('provider failed')]) as cli:
                with self.assertRaisesRegex(WorkspaceError, 'provider failed'):
                    self.read()
                self.assertEqual(cli.call_args_list, self.calls[:idx + 1])

    def dual_fixture(self):
        self.snapshot['definition']['tasks'] = [
            {'id': 'pdf-builder', 'task': {'guide': 'PDF delivery contract: dual-v2.\n'}}]
        self.pr['base']['sha'] = BASE
        self.report = dict(pr_number=1, head_sha=HEAD, base_sha=BASE, comment_id=COMMENT,
                           baseline_attachment_id=BASELINE, redline_attachment_id=ATTACHMENT,
                           exit_code=0, missing_references=0, serious_warnings=0, baseline_page_count=12,
                           page_count=14, redline_method='latexdiff', full_manuscript=True, body_highlighted=True)
        self.dual = {**self.candidate, **self.report}
        self.route = 'https://multica.example/deploy'
        redline_path = f'/api/attachments/{ATTACHMENT}/download'
        self.redline = {**self.pdf, 'download_url': redline_path, 'markdown_url': self.route + redline_path}
        self.baseline = {k: v for k, v in self.pdf.items() if k != 'download_url'}
        self.baseline.update(id=BASELINE, filename='baseline.pdf')
        self.delivery = {**self.comment, 'source_task_id': BUILDER_RUN,
                         'attachments': [self.baseline, self.redline], 'content': '\n'.join((
                             f'{self.route}/api/attachments/{BASELINE}/download',
                             self.redline['markdown_url'], 'https://github.com/owner/paper/pull/1'))}

    def test_dual_candidate_returns_only_verified_links_and_keeps_redline_alias(self):
        self.dual_fixture()
        with patch.object(gh, '_cli', side_effect=[self.issue, self.pr, [self.delivery]]) as cli:
            result = self.read(builder_run_id=BUILDER_RUN, candidate={
                **self.dual, 'pr_url': 'not used', 'baseline_pdf_url': 'not used', 'redline_pdf_url': 'not used'})
        self.assertEqual(cli.call_args_list, self.calls)
        self.assertEqual(result, {**self.candidate, 'repository': 'owner/paper', 'base_sha': BASE,
                                 'baseline_attachment_id': BASELINE, 'redline_attachment_id': ATTACHMENT,
                                 'baseline_pdf_url': f'{self.route}/api/attachments/{BASELINE}/download',
                                 'redline_pdf_url': self.redline['markdown_url'],
                                 'pr_url': 'https://github.com/owner/paper/pull/1'})

    def test_dual_contract_refuses_downgrades_and_invalid_evidence_before_io(self):
        self.dual_fixture()
        invalid = [self.candidate]
        for field in ('baseline_attachment_id', 'redline_attachment_id', 'base_sha', 'body_highlighted'):
            invalid.append({k: v for k, v in self.dual.items() if k != field})
        invalid.extend({**self.dual, key: value} for key, value in (
            ('baseline_attachment_id', ATTACHMENT), ('attachment_id', BASELINE), ('base_sha', HEAD),
            ('redline_method', 'source_diff'), ('body_highlighted', False), ('full_manuscript', 1),
            ('missing_references', 1), ('baseline_page_count', True), ('page_count', 0)))
        with patch.object(gh, '_cli') as cli:
            for candidate in invalid:
                with self.subTest(candidate=candidate), self.assertRaises(WorkspaceError):
                    self.read(candidate=candidate, builder_run_id=BUILDER_RUN, require_dual=False)
            with self.assertRaisesRegex(WorkspaceError, 'completed builder Run ID'):
                self.read(candidate=self.dual)
            cli.assert_not_called()

    def test_dual_report_pins_writer_candidate_and_rejects_unknown_fields(self):
        self.dual_fixture()
        writer = dict(head_sha=HEAD, pr_number=1, base_sha=BASE)
        self.assertEqual(validate_dual_pdf_report(self.report, writer), self.report)
        for key, value in [('head_sha', 'ef' * 20), ('pr_number', 2), ('base_sha', 'ef' * 20),
                           ('attachment_id', ATTACHMENT), ('exit_code', False)]:
            with self.subTest(key=key), self.assertRaises(WorkspaceError):
                validate_dual_pdf_report({**self.report, key: value}, writer)

    def test_dual_candidate_rejects_live_base_drift_before_reading_pdf(self):
        self.dual_fixture()
        self.pr['base']['sha'] = 'ef' * 20
        with patch.object(gh, '_cli', side_effect=[self.issue, self.pr]) as cli:
            with self.assertRaisesRegex(WorkspaceError, 'exact PR base'):
                self.read(candidate=self.dual, builder_run_id=BUILDER_RUN)
        self.assertEqual(cli.call_args_list, self.calls[:2])

    def test_dual_candidate_rejects_off_thread_or_unattributed_or_unverified_attachment(self):
        self.dual_fixture()
        rows = [
            ([{**self.delivery, 'attachments': [self.redline]},
              {**self.delivery, 'id': OTHER, 'parent_id': COMMENT}], 'one exact PDF attachment'),
            ([{**self.delivery, 'source_task_id': OTHER}], 'current completed builder Run'),
            ([{**self.delivery, 'content': ''}], 'all three verified direct URLs'),
            ([{**self.delivery, 'parent_id': OTHER}], 'parent review comment'),
        ]
        for key, value, error in [('comment_id', OTHER, 'bound paper comment'),
                                  ('uploader_id', OTHER, 'bound paper comment'),
                                  ('content_type', 'text/plain', 'nonempty PDF'),
                                  ('markdown_url', 'https://storage.example/false', 'direct download URL')]:
            rows.append(([{**self.delivery, 'attachments': [{**self.baseline, key: value}, self.redline]}], error))
        for thread, error in rows:
            with self.subTest(error=error), patch.object(gh, '_cli', side_effect=[self.issue, self.pr, thread]):
                with self.assertRaisesRegex(WorkspaceError, error):
                    self.read(candidate=self.dual, builder_run_id=BUILDER_RUN)
