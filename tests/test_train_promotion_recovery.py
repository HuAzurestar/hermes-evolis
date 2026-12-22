"""Synthetic provider readbacks only; no approvals, real references or remote writes."""

from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from evolis.connectors.git.workspace import WorkspaceError
from evolis.train import promotion
from evolis.workflows.release_promote import release_promotion as release

__all__: list[str] = []
_TASK = 'verify-promote'
_NUMBER = 17


class DraftRecoveryTests(TestCase):
    def setUp(self):
        self.snapshot = dict(run_id='a' * 32, decisions=[], control=dict(
            binding=dict(binding_id='binding'), stop_revision=3, claims={_TASK: dict(claim_id='claim')}))
        native = dict(promotion_run_id=self.snapshot['run_id'], manifest_digest='b' * 64)
        self.head = 'c' * 40
        self.plan = dict(branch='candidate', base_branch='develop', base_sha='d' * 40, repository='fixture/repo',
                         train=dict(native=native, pack_id='e' * 32, head_sha=self.head, tree_sha='f' * 40))
        self.facts = dict(self.plan, head_sha=self.head, tree_sha='f' * 40)
        self.authorize = Mock(side_effect=AssertionError('Recovery attempted a write'))

    def recover(self):
        with patch.object(release.gh, '_gh', return_value=[dict(number=_NUMBER)]) as lookup:
            result = release.publish_draft(self.snapshot, None, self.facts, self.authorize)
            lookup.assert_called_once()
            if 'body' in lookup.call_args.kwargs or result != _NUMBER:
                self.fail('Expected exact readback only')

    @contextmanager
    def denied(self):
        try:
            yield
        except WorkspaceError as exc:
            if str(exc) != 'native_publish_reconcile_required':
                raise
        else:
            self.fail('unverified recovery permitted')

    def test_foreign_draft_is_not_recovered_by_matching_head(self):
        with self.denied():
            self.recover()

    def intent(self, kind):
        return dict(kind='delivery_write_intent', task_name=_TASK, tool_name=release.VERIFY, call_id=kind,
                    write_key=kind + ':' + self.head, binding_id='binding', claim_id='claim', stop_revision=3,
                    push_scope=promotion.publish_scope(self.plan))

    def test_lost_reply_requires_both_ordered_intents_in_current_scope(self):
        push, draft = self.intent('push'), self.intent('draft')
        self.snapshot['decisions'] = [push, draft]
        self.recover()
        for rows in ([push], [draft], [draft, push], [push, draft, draft], [push, dict(draft, claim_id='other')],
                     [push, dict(draft, binding_id='other')], [dict(push, stop_revision=1), draft],
                     [push, dict(draft, push_scope={})], [push, dict(draft, late_after_takeover=True)]):
            self.snapshot['decisions'] = rows
            with self.denied():
                self.recover()
        self.authorize.assert_not_called()

    def test_manual_number_does_not_bypass_reconciliation_or_draft_state(self):
        tested = dict(kind='task_tool_finished', status='ok', tool_name=release.VERIFY, task_name=_TASK,
                      claim_id='claim', binding_id='binding', result=dict(self.facts, state='local_tests_passed'))
        rows: list[dict] = [tested]
        self.snapshot.update(decisions=rows, task_states={})
        pr = dict(draft=True, merged=False, state='open')

        def verify():
            args = {'pr_number': _NUMBER}
            return release.execute(None, self.snapshot, Path.cwd(), release.VERIFY, args, self.authorize)

        with (patch.object(release, '_origin', return_value=self.plan['repository']),
              patch.object(release, 'prior', return_value=self.plan),
              patch.object(release.train_rollback, 'promotion_authorizers',
                           return_value=(self.plan, self.authorize, self.authorize)),
              patch.object(release, 'validate_head', return_value=(self.head, self.facts['tree_sha'])),
              patch.object(release.gh, '_remote', return_value=self.head),
              patch.object(release, 'pr_facts', return_value=pr) as lookup):
            with self.denied():
                verify()
            lookup.assert_not_called()
            rows.extend([self.intent('push'), self.intent('draft')])
            if verify()['pr_number'] != _NUMBER:
                self.fail('Did not read back the exact Draft')
            pr['draft'] = False
            try:
                verify()
            except WorkspaceError:
                self.authorize.assert_not_called()
            else:
                self.fail('Non-Draft adopted before Ready')

    def test_partial_and_unknown_outcomes_never_repost(self):
        push, draft = self.intent('push'), self.intent('draft')
        for rows, remote in (([], self.head), ([push], None), ([push, draft], self.head)):
            self.snapshot['decisions'] = rows
            with (patch.object(release.gh, '_gh', return_value=[]) as lookup,
                  patch.object(release.gh, '_remote', return_value=remote),
                  patch.object(release, 'approval', return_value=None), self.denied()):
                release.publish_draft(self.snapshot, None, self.facts, self.authorize)
            lookup.assert_called_once()
        self.authorize.assert_not_called()
