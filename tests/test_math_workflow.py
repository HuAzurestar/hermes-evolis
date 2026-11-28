from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis import math_workflow as math
from evolis.asset_install import AssetManager
from evolis.workspace import WorkspaceError


class MathWorkflowTests(unittest.TestCase):
    def test_bundled_asset_installs_in_disposable_profile(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            assets = AssetManager(profile)
            assets.mutate('add', 'math-paper')
            definition = assets._bundle('math-paper')
            nodes = [(node.id, list(node.rely)) for node in definition.tasks]
            stages = ['intake', 'plan', 'lean', 'writer', 'pdf-builder', 'review']
            self.assertEqual(nodes, [(s, stages[i-1:i] if i else []) for i, s in enumerate(stages)])
            self.assertTrue((profile / 'workflow' / 'math-paper.yaml').is_file())
            self.assertEqual(len(list((profile / 'task').glob('*.yaml'))), len(stages))

    def test_only_authenticated_current_revision_restarts_the_affected_roles(self):
        snapshot = {'definition': {'id': 'math-paper'}, 'control': {'binding': {'binding_id': 'owner'}},
                    'decisions': [{'kind': 'task_tool_finished', 'task_name': 'review', 'tool_name': math.REVIEW,
                                   'status': 'ok', 'binding_id': 'owner', 'claim_id': 'claim', 'call_id': 'receipt',
                                   'result': {'state': 'revision_required', 'restart_roles': ['writer', 'pdf-builder'],
                                              'reason': 'Rewrite paragraph.', 'identity': {'pr_number': 42}}}]}
        states, metadata = math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})
        self.assertEqual(states, {'writer': 'P', 'pdf-builder': 'C', 'review': 'C'})
        self.assertEqual(metadata['identity'], {'pr_number': 42})
        for claim, receipt in [('old', 'receipt'), ('claim', 'unverified')]:
            with self.assertRaises(WorkspaceError):
                math.revision(snapshot, 'review', claim, {'call_id': receipt})
        snapshot['decisions'][0]['late_after_takeover'] = True
        with self.assertRaises(WorkspaceError):
            math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})

    def test_review_moves_only_bound_parent_and_readback_is_idempotent(self):
        plan = {'repository': 'Owner/Paper'}
        snapshot = {'decisions': []}
        issue = {'issue_id': 'parent'}
        command = ['multica', 'issue', 'comment']
        with (patch.object(math, '_context', return_value=(issue, command)),
              patch.object(math, '_issue_row', side_effect=[{'status': 'in_progress'}, {'status': 'in_review'},
                                                          {'status': 'in_review'}]),
              patch.object(math.gh, '_cli') as cli):
            authorize = Mock()
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
        authorize.assert_called_once_with(reserve=True, write_key='math-review:1')
        cli.assert_called_once_with(['multica', 'issue', 'status', 'parent', 'in_review', '--no-start', '--output', 'json'],
                                    'Multica paper review status', 'worktree')
