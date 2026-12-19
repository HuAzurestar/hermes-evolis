"""Review prerequisites must hold even when resuming a pre-gate promotion."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from evolis.connectors.git.workspace import WorkspaceError
from evolis.workflows.release_promote import release_promotion as promotion


class PromotionPreflightTests(unittest.TestCase):
    def setUp(self):
        self.issue = {
            'workspace_id': str(uuid4()), 'issue_id': str(uuid4()),
            'roles': {'reviewer': {'agent_id': str(uuid4())}},
        }
        self.scope = {'tracker': 'multica', 'issue': self.issue, 'promotion_source_run': 'a' * 32}
        self.authorize = Mock()
        self.enter_patch('_origin', promotion.EVOLIS_REPO)
        self.source = self.enter_patch('from_run', ('release-20261129035249-736', 'b' * 40))
        self.prepare = self.enter_patch('prepare', {'ready': True})
        self.enter_patch('prior', {})
        self.validate = self.enter_patch('validate_head', ('c' * 40, 'd' * 40))
        self.tests = self.enter_patch('test_candidate', None)
        self.publish = self.enter_patch('publish_draft', None)

    def enter_patch(self, name, result):
        target = patch.object(promotion, name, return_value=result)
        self.addCleanup(target.stop)
        return target.start()

    def execute(self, scope, tool, args, *, review=True):
        states = {promotion.STAGES[tool]: 'R'}
        if review:
            states['review'] = 'C'
        snapshot = {'task_states': states, 'execution_scope': scope, 'decisions': []}
        return promotion.execute(None, snapshot, Path.cwd(), tool, args, self.authorize)

    def test_invalid_frozen_binding_blocks_prepare_and_resumed_verify(self):
        invalid = [
            {'tracker': 'none'},
            {**self.scope, 'tracker': 'none'},
            {'tracker': 'multica'},
            {**self.scope, 'issue': {**self.issue, 'issue_id': 'bad'}},
            {**self.scope, 'issue': {**self.issue, 'workspace_id': None}},
            {**self.scope, 'issue': {**self.issue, 'roles': {}}},
            {**self.scope, 'issue': {**self.issue, 'roles': {'reviewer': 'invalid'}}},
        ]
        for index, scope in enumerate(invalid):
            for tool, args in (
                (promotion.PREPARE, {'target': 'develop'}),
                (promotion.VERIFY, {}),
                (promotion.VERIFY, {'debug': True}),
                (promotion.VERIFY, {'publish': True}),
            ):
                with self.subTest(case=index, tool=tool, args=args), self.assertRaisesRegex(
                    WorkspaceError, 'Cancel.*issue_url',
                ):
                    self.execute(scope, tool, args)
        for operation in (self.source, self.authorize, self.prepare, self.validate, self.tests, self.publish):
            operation.assert_not_called()

    def test_valid_binding_uses_pinned_run_and_allows_verification(self):
        self.assertTrue(self.execute(self.scope, promotion.PREPARE, {'target': 'develop'})['ready'])
        self.source.assert_called_once_with(None, promotion.EVOLIS_REPO, self.scope['promotion_source_run'])
        self.prepare.assert_called_once_with(
            Path.cwd(), promotion.EVOLIS_REPO, 'release-20261129035249-736', 'develop', source_commit='b' * 40,
        )
        self.assertEqual(self.execute(self.scope, promotion.VERIFY, {})['state'], 'local_tests_passed')
        self.tests.assert_called_once_with(Path.cwd(), 'c' * 40)
        self.publish.assert_not_called()

    def test_legacy_workflow_without_review_preserves_branch_input(self):
        scope = {'tracker': 'none'}
        args = {'source_branch': 'release-20261129035249-736', 'target': 'develop'}
        self.assertTrue(self.execute(scope, promotion.PREPARE, args, review=False)['ready'])
        self.source.assert_not_called()
        self.assertEqual(self.execute(scope, promotion.VERIFY, {}, review=False)['state'], 'local_tests_passed')
        self.tests.assert_called_once_with(Path.cwd(), 'c' * 40)
