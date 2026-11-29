import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis import builtin_math_paper as math_paper
from evolis.builtin_math_paper import preflight, review_identity, review_outcome
from evolis.multica_intake import BIND
from evolis.task_tools import preflight_task_tool
from evolis.workspace import WorkspaceError

WORKSPACE = '00000000-0000-4000-8000-000000000001'
ISSUE = '00000000-0000-4000-8000-000000000002'
LEAN = '00000000-0000-4000-8000-000000000003'
WRITER = '00000000-0000-4000-8000-000000000004'
PDF = '00000000-0000-4000-8000-000000000005'


class MathPaperPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'evolis').mkdir()
        self.bound = {'workspace_id': WORKSPACE, 'issue_id': ISSUE, 'repository': 'Owner/Paper'}
        self.snapshot = {'definition': {'id': 'math-paper'}, 'decisions': [
            {'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok', 'multica_binding': self.bound}]}
        self.roles = {'lean': {'agent_id': LEAN, 'platform': 'windows'},
                      'writer': {'agent_id': WRITER}, 'pdf-builder': {'agent_id': PDF, 'platform': 'windows'}}
        self.policy: dict[str, object] = {'repository': 'owner/paper', 'lean_dir': '.', 'tex_entry': 'paper/main.tex'}
        self.configure()

    def configure(self, workspace=WORKSPACE):
        (self.root / 'evolis' / 'multica-roles.json').write_text(json.dumps(
            {'multica_workspace_id': workspace, 'roles': self.roles}), encoding='utf-8')

    def run_preflight(self):
        return preflight(self.root, self.snapshot, self.policy)

    def test_order_scope_and_platforms(self):
        result = self.run_preflight()
        self.assertEqual((result['workspace_id'], result['issue_id'], result['repository']),
                         (WORKSPACE, ISSUE, 'Owner/Paper'))
        self.assertEqual(list(result['roles'].items()), [
            ('lean', {'stage': 1, 'agent_id': LEAN, 'platform': 'windows'}),
            ('writer', {'stage': 2, 'agent_id': WRITER}),
            ('pdf-builder', {'stage': 3, 'agent_id': PDF, 'platform': 'windows'})])

    def test_roles_must_be_distinct_and_complete(self):
        self.roles['writer']['agent_id'] = LEAN
        self.configure()
        with self.assertRaisesRegex(WorkspaceError, 'distinct'):
            self.run_preflight()
        del self.roles['pdf-builder']
        self.configure()
        with self.assertRaisesRegex(WorkspaceError, 'pdf-builder'):
            self.run_preflight()

    def test_wrong_workspace_and_absent_binding_rejected(self):
        self.configure(workspace=ISSUE)
        with self.assertRaisesRegex(WorkspaceError, 'verified Run issue binding'):
            self.run_preflight()
        self.configure()
        self.snapshot['decisions'][0]['late_after_stop'] = True
        with self.assertRaisesRegex(WorkspaceError, 'verified Run issue binding'):
            self.run_preflight()

    def test_wrong_repository_and_workflow_rejected(self):
        self.policy['repository'] = 'owner/other'
        with self.assertRaisesRegex(WorkspaceError, 'repository'):
            self.run_preflight()
        self.snapshot['definition']['id'] = 'evolis-development'
        with self.assertRaisesRegex(WorkspaceError, 'math-paper Run'):
            self.run_preflight()

    def test_path_must_be_portable_and_relative(self):
        for path in (None, '/main.tex', 'paper/../main.tex', 'C:/main.tex', 'paper\\main.tex',
                     'paper//main.tex', 'paper/NUL.tex', 'paper /main.tex', 'paper/main.pdf'):
            with self.subTest(path=path), self.assertRaisesRegex(WorkspaceError, 'paths'):
                self.policy['tex_entry'] = path
                self.run_preflight()
        self.policy['tex_entry'] = 'paper/论文.tex'
        self.policy['lean_dir'] = 'proofs/lean'
        self.assertEqual(self.run_preflight()['tex_entry'], 'paper/论文.tex')
        self.policy['lean_dir'] = '../proofs'
        with self.assertRaisesRegex(WorkspaceError, 'paths'):
            self.run_preflight()


    def test_plan_reads_operator_config_and_validates_bound_parent(self):
        reviewer = '00000000-0000-4000-8000-000000000006'
        config = self.root / 'evolis' / 'math-paper.json'
        config.write_text(json.dumps({**self.policy, 'reviewer_id': reviewer}), encoding='utf-8')
        with (patch.object(math_paper, '_context', return_value=(self.bound, ['cli'])) as context,
              patch.object(math_paper, '_issue_row') as issue):
            result = math_paper.execute_plan(self.root, self.snapshot, 'worktree', {})
            self.assertEqual(result, {**self.run_preflight(), 'reviewer_id': reviewer, 'git_identity': None, 'ready': True})
            context.assert_called_once_with(self.root, self.snapshot, 'worktree', 'Owner/Paper')
            issue.assert_called_once_with(['cli'], 'worktree', self.bound)
            with self.assertRaisesRegex(WorkspaceError, 'empty arguments'):
                math_paper.execute_plan(self.root, self.snapshot, 'worktree', {'repository': 'other/repo'})
        config.write_text(json.dumps({**self.policy, 'reviewer_id': LEAN}), encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, 'cannot be one'):
            math_paper.configured_plan(self.root, self.snapshot, 'worktree')

    def test_plan_route_is_confined_to_its_git_task(self):
        plan = math_paper.PLAN
        self.assertIsNone(preflight_task_tool('math-paper', 'plan', plan, 'git'))
        self.assertIsNotNone(preflight_task_tool('math-paper', 'plan', plan, None))
        self.assertIsNotNone(preflight_task_tool('evolis-development', 'plan', plan, 'git'))
        self.assertIsNotNone(preflight_task_tool('math-paper', 'review', plan, 'git'))


class MathPaperReviewTests(unittest.TestCase):
    def setUp(self):
        self.reviewer = '00000000-0000-4000-8000-000000000006'
        self.candidate = {'workspace_id': WORKSPACE, 'issue_id': ISSUE, 'repository': 'Owner/Paper',
                          'comment_id': '00000000-0000-4000-8000-000000000007', 'attachment_id': PDF,
                          'pr_number': 1, 'head_sha': 'f' * 40}
        self.decision = {'author_type': 'member', 'author_id': self.reviewer,
                         'identity': review_identity(self.candidate), 'verdict': 'approve'}

    def test_no_decision_waits_and_human_approval_only_releases_review(self):
        self.assertEqual(review_outcome(self.candidate, None, reviewer_id=self.reviewer)['state'], 'in_review')
        result = review_outcome(self.candidate, self.decision, reviewer_id=self.reviewer)
        self.assertEqual(result, {'state': 'approved', 'identity': self.decision['identity']})

    def test_head_attachment_comment_and_pr_must_match(self):
        for field, value in [('attachment_id', LEAN), ('comment_id', LEAN), ('head_sha', '0' * 40),
                             ('pr_number', 2), ('issue_id', LEAN), ('repository', 'owner/elsewhere')]:
            with self.subTest(field=field), self.assertRaisesRegex(WorkspaceError, 'current PDF'):
                review_outcome({**self.candidate, field: value}, self.decision, reviewer_id=self.reviewer)
        forged = {**self.decision, 'identity': {**review_identity(self.candidate), 'pr_number': True}}
        with self.assertRaisesRegex(WorkspaceError, 'current PDF'):
            review_outcome(self.candidate, forged, reviewer_id=self.reviewer)

    def test_agent_and_unauthorized_member_cannot_release_review(self):
        for fields in ({'author_type': 'agent'}, {'author_id': LEAN}):
            with self.subTest(fields=fields), self.assertRaisesRegex(WorkspaceError, 'human reviewer'):
                review_outcome(self.candidate, {**self.decision, **fields}, reviewer_id=self.reviewer)

    def test_rework_routes_and_rebuilt_pdf_requires_fresh_review(self):
        for category, roles in [('proof', ['lean', 'writer', 'pdf-builder']),
                                ('writing', ['writer', 'pdf-builder']), ('layout', ['writer', 'pdf-builder']),
                                ('latex', ['writer', 'pdf-builder'])]:
            with self.subTest(category=category):
                revision = {**self.decision, 'verdict': 'revise', 'category': category, 'reason': 'Revise first.'}
                result = review_outcome(self.candidate, revision, reviewer_id=self.reviewer)
                self.assertEqual((result['state'], result['restart_roles']), ('revision_required', roles))
        rebuilt = {**self.candidate, 'attachment_id': LEAN}
        self.assertEqual(review_outcome(rebuilt, None, reviewer_id=self.reviewer)['state'], 'in_review')
        with self.assertRaisesRegex(WorkspaceError, 'current PDF'):
            review_outcome(rebuilt, self.decision, reviewer_id=self.reviewer)
        approved = {**self.decision, 'identity': review_identity(rebuilt)}
        self.assertEqual(review_outcome(rebuilt, approved, reviewer_id=self.reviewer)['state'], 'approved')

    def test_invalid_candidate_and_ambiguous_revision_rejected(self):
        with self.assertRaisesRegex(WorkspaceError, 'verified paper issue'):
            review_outcome({**self.candidate, 'head_sha': 'short'}, None, reviewer_id=self.reviewer)
        for category, reason in [('other', 'explain'), ('proof', ' '), (['proof'], 'explain')]:
            with self.subTest(category=category), self.assertRaisesRegex(WorkspaceError, 'category and a reason'):
                review_outcome(self.candidate, {**self.decision, 'verdict': 'revise', 'category': category,
                                              'reason': reason}, reviewer_id=self.reviewer)

    def test_native_review_readback(self):
        import json
        from unittest.mock import patch
        from evolis import builtin_math_paper as math

        snapshot = {'definition': {'id': 'math-paper'}}
        issue = {'workspace_id': WORKSPACE, 'issue_id': ISSUE, 'repository': 'owner/paper'}
        anchor = self.candidate['comment_id']
        body = {'verdict': 'approve', 'identity': review_identity(self.candidate)}
        row = {'id': LEAN, 'parent_id': anchor, 'author_type': 'member',
               'author_id': self.reviewer, 'content': json.dumps(body)}

        def read(decision_id: str | None = LEAN, candidate=self.candidate):
            return math.read_review('profile', snapshot, 'worktree', candidate,
                                    reviewer_id=self.reviewer, decision_comment_id=decision_id)

        with (patch.object(math, '_context', return_value=(issue, ['cli'])),
              patch.object(math, '_issue_row') as read_issue,
              patch.object(math, '_comments', return_value=[{'id': anchor}, row]) as comments):
            self.assertEqual(read(None)['state'], 'in_review')
            comments.assert_not_called()
            self.assertEqual(read(), {'state': 'approved', 'identity': body['identity'],
                                      'decision_comment_id': LEAN})
            read_issue.assert_called_with(['cli'], 'worktree', issue)
            comments.assert_called_once_with(['cli'], 'worktree', issue, '--thread', anchor, '--full')
            with self.assertRaisesRegex(WorkspaceError, 'current PDF'):
                read(candidate={**self.candidate, 'attachment_id': LEAN})
            with self.assertRaisesRegex(WorkspaceError, 'outside the bound'):
                read(candidate={**self.candidate, 'issue_id': LEAN})
            for overrides, error in [({'author_type': 'agent'}, 'human reviewer'),
                                     ({'source_task_id': LEAN}, 'human reviewer'),
                                     ({'parent_id': None}, 'direct reply'),
                                     ({'content': '{"verdict":0,"verdict":1}'}, 'JSON PDF decision'),
                                     ({'content': json.dumps({**body, 'author_id': self.reviewer})}, 'authorship')]:
                with self.subTest(overrides=overrides), self.assertRaisesRegex(WorkspaceError, error):
                    comments.return_value = [{'id': anchor}, {**row, **overrides}]
                    read()
