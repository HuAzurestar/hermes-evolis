"""A retry after an ambiguous write must still see the exact Ready attempt."""

from unittest import TestCase
from unittest.mock import Mock, patch

from evolis.connectors.github.github_delivery import TransientNetworkError
from evolis.connectors.github.release_observer import READY_TITLE
from evolis.workflows.development import builtin_pipeline
from evolis.workflows.release_promote import release_promotion as promotion


class ReadyRetryTests(TestCase):
    def test_retry_refuses_replaced_or_unverifiable_attempt(self):
        head, base, tree = 'a' * 40, 'b' * 40, 'c' * 40
        policy = {'repository': 'owner/repo', 'base_branch': 'develop'}
        facts = dict(policy, head_sha=head, base_sha=base, tree_sha=tree, pr_number=17, policy=policy)
        pr = dict(state='open', merged=False, draft=False, mergeable=True, mergeable_state='clean',
                  number=17, head={'sha': head}, base={'sha': base, 'ref': 'develop'})
        intent = dict(kind='delivery_write_intent', tool_name=promotion.LAND, write_key='ready:' + head,
                      call_id='ready', ready_after=10)
        ready = dict(id=11, run_attempt=1, event='pull_request', head_sha=head, display_title=READY_TITLE,
                     pull_requests=[pr], status='completed', conclusion='success')
        edited = dict(ready, id=12, display_title='Evolis Release CI: edited')
        later = dict(ready, id=13)
        for change in ({'run_attempt': 2}, {'run_attempt': '1'}, {'run_attempt': None}, {'display_title': None},
                       {'pull_requests': []}, {'conclusion': 'failure'}, {'status': 'in_progress'}):
            with self.subTest(change=change):
                self.check_retry(facts, pr, intent, [later, edited, ready], change)

    def check_retry(self, facts, pr, intent, rows, change):
        snapshot = {'decisions': [intent]}
        reserve = Mock()
        initial = dict(total_count=len(rows), workflow_runs=rows)
        after = dict(initial, workflow_runs=[*rows[:-1], dict(rows[-1], **change)])
        actor = {'login': 'owner'}
        with (patch.object(promotion.gh, '_gh', side_effect=[initial, initial, actor, after]) as api,
              patch.object(promotion.gh, '_merge_exact', side_effect=TransientNetworkError('EOF')) as send,
              patch.object(promotion, 'pr_facts', return_value=pr),
              patch.object(promotion, 'validate_head', return_value=(facts['head_sha'], facts['tree_sha'])),
              patch.object(promotion, 'approval', return_value=None),
              patch.object(promotion, 'check_ci_tree') as check,
              patch.object(builtin_pipeline, '_merge_permission', return_value=True)):
            try:
                promotion.land_direct(None, snapshot, 'worktree', facts, pr, reserve)
            except promotion.WorkspaceError as exc:
                if 'Merge retry denied' not in str(exc):
                    raise
            else:
                self.fail('Changed Ready attempt authorized a second merge request')
        check.assert_called_once_with('worktree', facts, rows[-1])
        send.assert_called_once_with('worktree', 'repos/owner/repo/pulls/17', facts['head_sha'])
        reserve.assert_called_once_with(reserve=True, write_key='merge:' + facts['head_sha'])
        if '/actions/workflows/release-ci.yml/runs?' not in api.call_args.args[1]:
            self.fail('Missing fresh Release CI read before retry')
