"""Offline checks for the read-only POLA-97 math-paper boundary."""
from copy import deepcopy
from pathlib import Path
from typing import Any
import unittest
from unittest.mock import patch

import evolis.math_landing as land
from evolis.workspace import WorkspaceError


REPO, BASE, HEAD, LEAN = 'example/paper', 'a' * 40, 'b' * 40, 'c' * 40
DECISION = '11111111-1111-4111-8111-111111111111'
IDENTITY = dict(repository=REPO, pr_number=17, head_sha=HEAD,
                comment_id='22222222-2222-4222-8222-222222222222',
                attachment_id='33333333-3333-4333-8333-333333333333',
                issue_id='44444444-4444-4444-8444-444444444444',
                workspace_id='55555555-5555-4555-8555-555555555555')


class MathLandingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path('/unused-profile')
        self.cwd = Path('/unused-worktree')
        review = dict(state='approved', ready=True, identity=deepcopy(IDENTITY), decision_comment_id=DECISION)
        self.snapshot: dict[str, Any] = dict(definition={'id': 'math-paper'}, task_states={'review': 'S'}, decisions=[])
        for task, tool, result in [('lean', 'evolis_math_lean', {'deliverable': {'head_sha': LEAN}}),
                                   ('review', land.math.REVIEW, review)]:
            binding = dict(task_name=task, claim_id=f'claim-{task}', binding_id='binding')
            self.snapshot['decisions'].extend([
                dict(kind='task_tool_finished', call_id=task, status='ok', tool_name=tool, result=result, **binding),
                dict(kind='checkout', action='success', to='S', metadata={'call_id': task}, **binding),
            ])
        self.mock(land, 'bound_worktree', self.cwd)
        self.mock(land, 'github_origin', (f'https://github.com/{REPO}.git', REPO))
        self.mock(land.gh, '_origin', None)
        self.mock(land.math, '_verified_plan', {'reviewer_id': 'configured-member'})
        self.pdf = self.mock(land.math, '_current_pdf', deepcopy(IDENTITY))
        self.review = self.mock(land.paper, 'read_review', {k: v for k, v in review.items() if k != 'ready'})
        self.write = self.mock(land.gh, '_cli', None)
        self.multica_write = self.mock(land.gh, '_multica_cli', None)
        self.mock(land.gh, '_ref', None).side_effect = lambda cwd, branch: 'refs/heads/' + branch
        self.remote = self.mock(land.gh, '_remote', None)
        self.remote.side_effect = lambda cwd, ref: {'refs/heads/draft': HEAD, 'refs/heads/main': BASE}[ref]
        self.pr = {'number': 17, 'head': {'repo': {'full_name': REPO}, 'sha': HEAD, 'ref': 'draft'},
                   'base': {'repo': {'full_name': REPO}, 'sha': BASE, 'ref': 'main'},
                   'state': 'open', 'merged': False, 'draft': True}
        self.github = self.mock(land.gh, '_gh', None)
        self.github.side_effect = self.read_github

    def mock(self, module, name, result):
        p = patch.object(module, name, return_value=result)
        self.addCleanup(p.stop)
        return p.start()

    def read_github(self, cwd, path):
        for ancestor in (BASE, LEAN):
            if path == f'repos/{REPO}/compare/{ancestor}...{HEAD}':
                return {'status': 'ahead', 'merge_base_commit': {'sha': ancestor}}
        if path == f'repos/{REPO}/pulls/17':
            return deepcopy(self.pr)
        raise AssertionError(f'Unexpected GitHub action: {path}')

    def tearDown(self):
        self.write.assert_not_called()
        self.multica_write.assert_not_called()

    def test_frozen_preferences_never_authorize_landing(self):
        for mode in ('direct', 'manual', 'multica'):
            self.snapshot['execution_scope'] = {'workflow_config': {'landing': {
                'landing_mode': mode, 'merge_method': 'merge', 'auto_ready_on_approve': True}}}
            with self.subTest(mode=mode):
                before = deepcopy(self.snapshot)
                result = land.preflight(self.root, self.snapshot)
                self.assertEqual(result['state'], 'separate_landing_authorization_required')
                self.assertEqual(result['landing_policy'], before['execution_scope']['workflow_config']['landing'])
                self.assertEqual((result['target_branch'], result['base_sha'], result['lean_head_sha']),
                                 ('main', BASE, LEAN))
                self.assertEqual(result['identity'], IDENTITY)
                self.assertEqual(self.snapshot, before)
        self.review.assert_called_with(self.root, self.snapshot, self.cwd, IDENTITY,
                                       reviewer_id='configured-member', decision_comment_id=DECISION)

    def test_legacy_defaults_are_read_only(self):
        result = land.preflight(self.root, self.snapshot)
        self.assertEqual(result['landing_policy'], {'landing_mode': 'manual', 'merge_method': 'merge',
                                                    'auto_ready_on_approve': False})

    def test_uncommitted_and_late_approval_cannot_preflight(self):
        checkout = self.snapshot['decisions'].pop()
        with self.assertRaisesRegex(WorkspaceError, 'accepted review receipt'):
            land.preflight(self.root, self.snapshot)
        self.snapshot['decisions'][-1]['late_after_takeover'] = True
        self.snapshot['decisions'].append(checkout)
        with self.assertRaisesRegex(WorkspaceError, 'accepted review receipt'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_preflight_requires_a_committed_decision_comment(self):
        del self.snapshot['decisions'][-2]['result']['decision_comment_id']
        with self.assertRaisesRegex(WorkspaceError, 'committed approval'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_incompatible_method_fails_closed(self):
        for method in ('squash', 'rebase'):
            self.snapshot['execution_scope'] = {'workflow_config': {'landing': {'merge_method': method}}}
            with self.subTest(method=method), self.assertRaisesRegex(WorkspaceError, 'requires the merge'):
                land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_changed_pdf_or_review_blocks_preflight(self):
        self.pdf.return_value = {**IDENTITY, 'attachment_id': DECISION}
        with self.assertRaisesRegex(WorkspaceError, 'PDF differs'):
            land.preflight(self.root, self.snapshot)
        self.pdf.return_value = IDENTITY
        self.review.return_value = {'state': 'revision_required'}
        with self.assertRaisesRegex(WorkspaceError, 'decision is no longer current'):
            land.preflight(self.root, self.snapshot)

    def test_source_or_base_drift_blocks_preflight(self):
        for head, base in ((LEAN, BASE), (HEAD, LEAN)):
            self.remote.side_effect = lambda cwd, ref: {'refs/heads/draft': head, 'refs/heads/main': base}[ref]
            with self.subTest(head=head, base=base), self.assertRaisesRegex(WorkspaceError, 'live head and target'):
                land.preflight(self.root, self.snapshot)
        self.remote.side_effect = [HEAD, BASE, HEAD, LEAN]
        with self.assertRaisesRegex(WorkspaceError, 'live head and target'):
            land.preflight(self.root, self.snapshot)

    def test_target_and_proof_must_be_ancestors(self):
        for sha, error in ((BASE, 'live target must be an ancestor'), (LEAN, 'accepted Lean commit')):
            self.github.side_effect = lambda cwd, path: ({'status': 'diverged'} if f'compare/{sha}' in path
                                                         else self.read_github(cwd, path))
            with self.subTest(sha=sha), self.assertRaisesRegex(WorkspaceError, error):
                land.preflight(self.root, self.snapshot)
