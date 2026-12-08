"""Fault injection at the GitHub boundary of promotion landing."""

from unittest import TestCase
from unittest.mock import Mock, patch

from evolis.connectors.github.github_delivery import TransientNetworkError
from evolis.workflows.development import builtin_pipeline
from evolis.workflows.release_promote import release_promotion as promotion


class PromotionMergeRecoveryTests(TestCase):
    def test_ambiguous_merge_reconciles_or_retries_once_under_the_same_reservation(self):
        head, base, tree = 'a' * 40, 'b' * 40, 'c' * 40
        facts = dict(repository='owner/repo', head_sha=head, base_sha=base, tree_sha=tree, pr_number=17)
        ready = dict(state='open', merged=False, draft=False, mergeable=True, mergeable_state='clean')
        merged = dict(state='closed', merged=True)
        denied = dict(authorization='now expired')
        ci = dict(id=2, status='completed', conclusion='success')
        for case in ('committed', 'retry', 'expired', 'drifted', 'twice'):
            with self.subTest(case=case):
                timeline = Mock()
                timeline.merge.side_effect = [TransientNetworkError('EOF'),
                                              TransientNetworkError('EOF') if case == 'twice' else merged]
                timeline.read.side_effect = [ready, merged if case == 'committed' else ready, ready]
                timeline.validate.side_effect = [(head, tree), (head, tree),
                                                 ('d' * 40, tree) if case == 'drifted' else (head, tree)]
                timeline.approval.side_effect = [None, None, None, denied if case == 'expired' else None]
                with (patch.object(promotion.gh, '_merge_exact', timeline.merge),
                      patch.object(promotion, 'pr_facts', timeline.read),
                      patch.object(promotion, 'validate_head', timeline.validate),
                      patch.object(promotion, 'approval', timeline.approval),
                      patch.object(promotion, 'check_ci_tree'),
                      patch.object(builtin_pipeline, '_merge_permission', return_value=True),
                      patch.object(builtin_pipeline, '_release_ci', return_value=ci),
                      patch.object(builtin_pipeline, '_evolis_checks', return_value=True)):
                    args = (None, {'decisions': []}, 'worktree', facts, ready, timeline.reserve)
                    if case in ('committed', 'retry'):
                        self.assertEqual(promotion.land_direct(*args).release_ci, ci)
                    else:
                        with self.assertRaises(promotion.WorkspaceError):
                            promotion.land_direct(*args)
                expected = ['merge:' + head]
                if case in ('retry', 'twice'):
                    expected.append('merge-retry:' + head)
                self.assertEqual([row.kwargs['write_key'] for row in timeline.reserve.call_args_list], expected)
                self.assertEqual([row.args for row in timeline.merge.call_args_list],
                                 [('worktree', 'repos/owner/repo/pulls/17', head)] * len(expected))
                methods = [row[0] for row in timeline.mock_calls if row[0] in ('merge', 'reserve', 'read')]
                self.assertEqual(methods[:4], ['read', 'reserve', 'merge', 'read'])
