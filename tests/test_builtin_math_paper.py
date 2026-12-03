import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis import builtin_math_paper as math_paper
from evolis.builtin_math_paper import preflight
from evolis.multica_intake import BIND
from evolis.task_tools import preflight_task_tool
from evolis.workflow_config import SCHEMA, load_effective, save_override, validate_override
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

    def test_paper_only_plan_uses_two_distinct_roles_without_lean(self):
        self.snapshot['execution_scope'] = {'workflow_config': {
            **self.policy, 'mode': 'paper_only', 'reviewer_id': LEAN,
            'roles': {'writer': {'agent_id': WRITER}, 'pdf-builder': {'agent_id': PDF}}}}
        with (patch.object(math_paper, '_context', return_value=(self.bound, ['cli'])),
              patch.object(math_paper, '_issue_row')):
            result = math_paper.execute_plan(self.root, self.snapshot, 'worktree', {})
            self.assertTrue(result['ready'])
            self.assertEqual(result['mode'], 'paper_only')
            self.assertEqual(result['roles'], {'writer': {'agent_id': WRITER, 'stage': 1},
                                              'pdf-builder': {'agent_id': PDF, 'stage': 2}})
            config = self.snapshot['execution_scope']['workflow_config']
            config['roles']['pdf-builder']['agent_id'] = WRITER
            with self.assertRaisesRegex(WorkspaceError, 'distinct'):
                math_paper.execute_plan(self.root, self.snapshot, 'worktree', {})
            config['roles']['pdf-builder']['agent_id'] = PDF
            config['mode'] = 'full'
            with self.assertRaisesRegex(WorkspaceError, 'Configure lean'):
                math_paper.execute_plan(self.root, self.snapshot, 'worktree', {})

    def test_absent_frozen_mode_stays_full_after_profile_edit(self):
        config = self.root / 'evolis' / 'math-paper.json'
        config.write_text(json.dumps({**self.policy, 'mode': 'paper_only', 'reviewer_id': ISSUE}), encoding='utf-8')
        with (patch.object(math_paper, '_context', return_value=(self.bound, ['cli'])),
              patch.object(math_paper, '_issue_row')):
            result = math_paper.execute_plan(self.root, self.snapshot, 'worktree', {})
        self.assertNotIn('mode', result)
        self.assertEqual(tuple(result['roles']), ('lean', 'writer', 'pdf-builder'))

    def test_workflow_config_defaults_and_validates_mode(self):
        default = load_effective(self.root, 'math-paper')
        self.assertEqual(default['mode'], 'full')
        for invalid in (None, False, 1, [], 'PAPER_ONLY', 'skip'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(WorkspaceError, 'full or paper_only'):
                validate_override({'schema': SCHEMA, 'mode': invalid}, 'math-paper')
        with self.assertRaisesRegex(WorkspaceError, 'require the math-paper'):
            validate_override({'schema': SCHEMA, 'mode': 'paper_only'}, 'generic-pr-development')
        save_override(self.root, 'math-paper', {'schema': SCHEMA, 'mode': 'paper_only'})
        self.assertEqual(load_effective(self.root, 'math-paper')['mode'], 'paper_only')
        self.assertEqual(default['mode'], 'full')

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
    def test_paper_only_disallows_proof_revision_but_can_revise_writing(self):
        identity = {'repository': 'owner/paper', 'pr_number': 4, 'head_sha': 'a' * 40, 'attachment_id': PDF}
        form = math_paper.review_form(identity, paper_only=True)
        self.assertEqual(form['questions'][1]['choices'], ['writing', 'layout', 'latex'])
        with self.assertRaisesRegex(ValueError, 'new Run in full mode'):
            math_paper.native_verdict(identity, ['Return for revision', 'proof', 'Revise'], paper_only=True)
        result = math_paper.native_verdict(identity, ['Return for revision', 'writing', 'Revise'], paper_only=True)
        self.assertEqual(result['restart_roles'], ['writer', 'pdf-builder'])

    def test_revision_routes_and_invalid_answers(self):
        identity = {'attachment_id': PDF}
        for category, roles in [('proof', ['lean', 'writer', 'pdf-builder']),
                                ('writing', ['writer', 'pdf-builder']),
                                ('layout', ['writer', 'pdf-builder']),
                                ('latex', ['writer', 'pdf-builder'])]:
            with self.subTest(category=category):
                result = math_paper.native_verdict(identity, ['Return for revision', category, 'Revise first.'])
                self.assertEqual((result['state'], result['restart_roles']), ('revision_required', roles))
        for answers in (['Return for revision', 'proof', ' '], ['Return for revision', '', 'Explain'],
                        ['Return for revision', 'writing', 'x' * 4001], ['Approve PDF', 'layout', '']):
            with self.subTest(answers=answers[:2]), self.assertRaisesRegex(ValueError, 'category and reason'):
                math_paper.native_verdict(identity, answers)

    def test_native_authority_requires_explicit_match_to_frozen_reviewer(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'evolis').mkdir()
            config = root / 'evolis' / 'math-paper.json'
            for policy in ({'reviewer_id': PDF}, {'reviewer_id': PDF, 'native_reviewer_id': LEAN},
                           {'reviewer_id': LEAN, 'native_reviewer_id': LEAN}):
                config.write_text(json.dumps(policy), encoding='utf-8')
                with self.assertRaisesRegex(WorkspaceError, 'native_reviewer_id'):
                    math_paper.require_native_reviewer(root, PDF)
            config.write_text(json.dumps({'reviewer_id': PDF, 'native_reviewer_id': PDF}), encoding='utf-8')
            math_paper.require_native_reviewer(root, PDF)
